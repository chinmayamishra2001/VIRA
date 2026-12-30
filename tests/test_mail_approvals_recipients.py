"""My Approvals lists only mail where the signed-in person is the one asked to decide: never mail they are only copied
on, and never a conversation whose newest mail moved the request to someone else. No mailbox or model is used."""
import pytest

mail_calendar = pytest.importorskip("mail_calendar")

ME = "approver@test.invalid"


def mail(mid, conv, when, subject="Please approve the purchase request", to=(ME,), cc=(), sender="req@test.invalid"):
    box = lambda addrs: [{"emailAddress": {"address": a, "name": "Ada Approver" if a == ME else a.split("@")[0]}} for a in addrs]
    return {"id": mid, "conversationId": conv, "receivedDateTime": when, "subject": subject, "bodyPreview": "",
            "from": {"emailAddress": {"address": sender}}, "toRecipients": box(to), "ccRecipients": box(cc)}


def pick(messages, asked=None):
    messages = sorted(messages, key=lambda m: m["receivedDateTime"], reverse=True)
    cands, replies, follows = mail_calendar._pick_candidates(messages, ME, asked or {}, {}, {})
    return [m["id"] for m in cands], replies


def test_role():
    assert mail_calendar._role(mail("a", "c", "1"), ME) == "to"
    assert mail_calendar._role(mail("a", "c", "1", to=("boss@test.invalid",), cc=(ME,)), ME) == "cc"
    assert mail_calendar._role(mail("a", "c", "1", to=("me@test.invalid", ME), cc=(ME,)), ME) == "to"   # in both: To wins
    assert mail_calendar._role(mail("a", "c", "1", to=("all-staff@test.invalid",)), ME) == "unlisted"


def test_mail_addressed_to_me_is_kept():
    assert pick([mail("a", "c1", "2026-12-01T10:00:00Z")])[0] == ["a"]


def test_mail_i_am_only_copied_on_is_dropped():
    assert pick([mail("a", "c1", "2026-12-01T10:00:00Z", to=("boss@test.invalid",), cc=(ME,))])[0] == []


def test_thread_moved_to_another_approver_is_dropped_entirely():
    older_to_me = mail("old", "c1", "2026-12-01T10:00:00Z")
    newer_cc_me = mail("new", "c1", "2026-12-02T10:00:00Z", subject="RE: Please approve the purchase request",
                       to=("other.approver@test.invalid",), cc=(ME,))
    assert pick([older_to_me, newer_cc_me])[0] == []


def test_newest_mail_to_me_still_counts_when_older_one_copied_me():
    older_cc = mail("old", "c1", "2026-12-01T10:00:00Z", to=("boss@test.invalid",), cc=(ME,))
    newer_to_me = mail("new", "c1", "2026-12-02T10:00:00Z", subject="RE: Please approve the purchase request")
    assert pick([older_cc, newer_to_me])[0] == ["new"]


def test_one_mail_per_conversation_and_other_threads_unaffected():
    got = pick([mail("a1", "c1", "2026-12-01T10:00:00Z"), mail("a2", "c1", "2026-12-02T10:00:00Z"),
                mail("b1", "c2", "2026-12-03T10:00:00Z", to=("x@test.invalid",), cc=(ME,)),
                mail("d1", "c3", "2026-12-04T10:00:00Z")])[0]
    assert got == ["d1", "a2"]


def test_my_own_mail_and_ticket_updates_are_skipped():
    assert pick([mail("mine", "c1", "2026-12-02T10:00:00Z", sender=ME),
                 mail("tk", "c2", "2026-12-02T10:00:00Z", subject="Requester Response Received for SR-123")])[0] == []


def test_reply_to_my_question_is_kept_even_if_i_am_copied():
    asked = {"c1": {"question": "Which cost centre?", "asked_at": "2026-12-01T12:00:00Z"}}
    ids, replies = pick([mail("r", "c1", "2026-12-02T10:00:00Z", subject="RE: cost centre", to=("x@test.invalid",), cc=(ME,))], asked)
    assert ids == ["r"] and "r" in replies


def test_owner_name_comes_from_the_mail():
    assert mail_calendar._owner_name([mail("a", "c", "1")], ME) == "Ada Approver"
    assert mail_calendar._owner_name([mail("a", "c", "1", to=("x@test.invalid",))], ME) == ""


# ---------------------------------------------------------------- notices are not asks

import pytest  # noqa: E402

import mail_approvals as _ma  # noqa: E402
import mail_calendar as _mc  # noqa: E402


@pytest.mark.parametrize("text", [
    "Approved: Leave request for 12 Jan",
    "Your leave request has been approved",
    "PO 4411 rejected by Finance",
    "Purchase requisition PR-208 was approved",
    "Approval completed for travel request TR-19",
    "Your access request has been submitted and is pending approval from your line manager",
    "Your expense claim #551 is awaiting approval by the HOD",
    "Request sent for approval to John Doe",
    "RE: Rejected - Overtime request",
])
def test_notices_are_dropped(text):
    assert _mc._is_notice(text)


@pytest.mark.parametrize("text", [
    "Leave request for 12 Jan - kindly approve",
    "Purchase requisition PR-208 awaiting your approval",
    "Expense claim #551 for your approval",
    "Please review and approve the attached contract",
    "Request for approval: travel to Lagos",
    "The previous request was approved; please approve the revised budget as well",
])
def test_real_asks_are_kept(text):
    assert not _mc._is_notice(text)
    assert _mc._looks_like_approval(text)


def test_notice_dropped_before_the_ai_step():
    me = "me@example.com"
    msgs = [
        {"id": "a", "conversationId": "c1", "subject": "Your leave request has been approved", "bodyPreview": "",
         "from": {"emailAddress": {"address": "hr@example.com"}}, "toRecipients": [{"emailAddress": {"address": me}}]},
        {"id": "b", "conversationId": "c2", "subject": "Leave request - kindly approve", "bodyPreview": "",
         "from": {"emailAddress": {"address": "staff@example.com"}}, "toRecipients": [{"emailAddress": {"address": me}}]},
    ]
    candidates, _, _ = _mc._pick_candidates(msgs, me, {}, {}, {})
    assert [c["id"] for c in candidates] == ["b"]


def test_verdicts_are_cached(monkeypatch):
    import asyncio as _a
    me = "me@example.com"
    _ma._verdicts.clear()
    mails = [{"id": f"g{i}", "internetMessageId": f"<m{i}@x>", "subject": f"Leave {i} - kindly approve",
              "toRecipients": [{"emailAddress": {"address": me}}]} for i in range(3)]
    sent = []

    async def fake(user_email, entries, owner_name=""):
        sent.append([e["idx"] for e in entries])
        return [{"idx": e["idx"], "what": f"leave {e['idx']}", "requested_by": "A", "due": ""} for e in entries if e["idx"] != 1]
    monkeypatch.setattr(_ma, "_classify_approvals", fake)
    entries = [{"idx": i} for i in range(3)]
    first = _a.run(_ma._classify_cached(me, entries, mails, set()))
    assert sorted(it["idx"] for it in first) == [0, 2] and sent == [[0, 1, 2]]
    # moved to VIRA_Approvals: new Graph ids, same internetMessageId -> no AI call
    moved = [{**m, "id": "moved-" + m["id"]} for m in mails]
    again = _a.run(_ma._classify_cached(me, entries, moved, set()))
    assert sorted(it["idx"] for it in again) == [0, 2] and len(sent) == 1
    # one new mail: only that one goes to the AI
    mails2 = moved + [{"id": "g3", "internetMessageId": "<m3@x>", "toRecipients": [{"emailAddress": {"address": me}}]}]
    _a.run(_ma._classify_cached(me, [{"idx": i} for i in range(4)], mails2, set()))
    assert sent[-1] == [3]
    # following the user's decision is a different question: judged again
    _a.run(_ma._classify_cached(me, [{"idx": 0}], mails2, {"moved-g0"}))
    assert sent[-1] == [0]
    _ma._verdicts.clear()


def test_failed_classification_is_not_cached(monkeypatch):
    import asyncio as _a
    _ma._verdicts.clear()

    async def down(*a, **k):
        return None
    monkeypatch.setattr(_ma, "_classify_approvals", down)
    mail = [{"id": "g", "internetMessageId": "<z@x>", "toRecipients": []}]
    assert _a.run(_ma._classify_cached("me@example.com", [{"idx": 0}], mail, set())) is None
    assert len(_ma._verdicts) == 0
