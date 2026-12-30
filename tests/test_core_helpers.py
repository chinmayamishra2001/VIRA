"""Fast checks of rules VIRA relies on everywhere: signed sessions, memo fields and blanks, which system an approval
comes from, and which mails count as approval requests. No database, mailbox, browser or model is used."""
import time

import pytest


# ---------------------------------------------------------------- signed sessions (web_auth)
web_auth = pytest.importorskip("web_auth")


def test_session_token_round_trip():
    token = web_auth.sign({"oid": "abc", "exp": int(time.time()) + 60})
    assert web_auth.unsign(token)["oid"] == "abc"


@pytest.mark.parametrize("bad", ["", "nonsense", "a.b", None])
def test_session_token_rejects_rubbish(bad):
    assert web_auth.unsign(bad) is None


def test_session_token_rejects_tampering_and_expiry():
    token = web_auth.sign({"oid": "abc", "exp": int(time.time()) + 60})
    body, sig = token.split(".", 1)
    forged = web_auth.sign({"oid": "someone-else", "exp": int(time.time()) + 60}).split(".", 1)[0]
    assert web_auth.unsign(forged + "." + sig) is None                       # someone else's payload, old signature
    assert web_auth.unsign(body + "." + sig[:-2] + ("AA" if sig[-2:] != "AA" else "BB")) is None
    assert web_auth.unsign(web_auth.sign({"oid": "abc", "exp": int(time.time()) - 1})) is None


# ---------------------------------------------------------------- memos (memo_module)
memo = pytest.importorskip("memo_module")


def test_blanks_in_order_once_each():
    d = {"to": "[[team]]", "subject": "Leave from [[date]]", "body": "From [[date]], [[ days ]] days. [[team]] again."}
    assert memo._blanks(d) == ["team", "date", "days"]


def test_clean_fields():
    out = memo._clean({"to": "  All \n staff ", "date": "24/12/2026", "dept": "h.r-1 x", "logo": "nope",
                       "body": "Line one\r\nLine two  ", "subject": "x" * 1000})
    assert out["to"] == "All staff"
    assert out["date"] == ""                              # only YYYY-MM-DD is kept
    assert out["dept"] == "HR-1X"
    assert out["logo"] == "company"                       # unknown logo choice falls back
    assert out["body"] == "Line one\nLine two"
    assert len(out["subject"]) == memo.LIMITS["subject"]


@pytest.mark.parametrize("dept,code", [("Human Resources", "HR"), ("Information Technology", "IT"), ("Finance", "FIN"),
                                       ("Legal", "LEG"), ("QA", "QA"), ("Health, Safety and Environment", "HSE"), ("", "")])
def test_department_codes(dept, code):
    assert memo._dept_code(dept) == code


# ---------------------------------------------------------------- approvals: where a mail comes from (approvals_page)
ap = pytest.importorskip("approvals_page")


@pytest.mark.parametrize("subject,key", [("RE: FW: Leave request", "leave request"), ("Re[2]: AW:  Budget   ok", "budget ok"),
                                         ("Plain", "plain"), ("", "")])
def test_subject_key(subject, key):
    assert ap.subject_key(subject) == key


@pytest.mark.parametrize("sender,email,subject,key", [
    ("Darwinbox", "noreply@darwinbox.in", "Leave approval", "darwinbox"),
    ("HR", "hr@company.test", "Darwin box: approve leave", "darwinbox"),
    ("Workflow", "wf@ariba.com", "PO approval", "sap"),
    ("Power Automate", "flow-noreply@microsoft.com", "Approval requested", "microsoft"),
    ("Ada", "ada@company.test", "Please approve my travel", "other"),
])
def test_system_of(sender, email, subject, key):
    assert ap.system_of(sender, email, subject) == key


# ---------------------------------------------------------------- approvals: which mails are requests (mail_calendar)
mc = pytest.importorskip("mail_calendar")


@pytest.mark.parametrize("text", ["Please approve the purchase order", "Leave request for next week", "Kindly grant me access to LinkedIn",
                                  "Awaiting your approval", "Timesheet for sign-off", "Request for payment of invoice 22"])
def test_looks_like_approval(text):
    assert mc._looks_like_approval(text)


@pytest.mark.parametrize("text", ["Lunch on Friday?", "Weekly newsletter", "Minutes of the town hall"])
def test_not_an_approval(text):
    assert not mc._looks_like_approval(text)


@pytest.mark.parametrize("subject", ["Requester Response Received for SR-1234", "Ticket has been updated: INC 77",
                                     "New comment added on ticket SR-9"])
def test_ticket_updates_are_not_approvals(subject):
    assert mc._TICKET_UPDATE.search(subject)


def test_approval_date_window():
    start, end, label = mc.approval_date_window({"days": 7})
    assert end is None and label == "the last 7 days"
    start, end, label = mc.approval_date_window({"start_date": "2026-01-10", "end_date": "2026-01-12"})
    assert (start.day, label) == (10, "10 Jan 2026 to 12 Jan 2026") and end is not None
    _, _, label = mc.approval_date_window({"days": 9999})
    assert label == "the last 90 days"                    # capped
