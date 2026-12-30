"""web_memory.py, the index: pairing web chat messages into exchanges, what is never stored, who a chat belongs to, and
(with VIRA_DB_TESTS=1, local database) sync, encryption, memory off and the forget controls."""
import asyncio
import os
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import web_memory
from conftest import TEST_EMAILS, TEST_OIDS

A, B = TEST_OIDS
NOW = datetime(2026, 12, 20, 12, 0)


def row(i, conversation, from_user, text, minutes_ago=60, **activity):
    return {"Id": i, "ConversationId": conversation, "FromUser": from_user,
            "CreatedDate": NOW - timedelta(minutes=minutes_ago), "activity": dict(activity, text=text)}


def test_exchanges_pair_each_message_with_its_replies_per_chat():
    rows = [row(1, "c1", True, "My laptop screen flickers"),
            row(2, "c2", True, "Book leave for Friday"),
            row(3, "c1", False, "Let's raise a ticket."),
            row(4, "c1", False, "Ticket #48213 created."),
            row(5, "c2", False, "Your leave request is in."),
            row(6, "c1", True, "Thanks"),
            row(7, "c1", False, "You're welcome!")]
    found, covered = web_memory.exchanges(rows, now=NOW)
    assert [(e["conversation"], e["user"], e["vira"]) for e in found] == [
        ("c1", "My laptop screen flickers", ["Let's raise a ticket.", "Ticket #48213 created."]),
        ("c2", "Book leave for Friday", ["Your leave request is in."]),
        ("c1", "Thanks", ["You're welcome!"])]
    assert covered == 7


def test_an_unanswered_message_waits_then_is_kept_alone():
    rows = [row(1, "c1", True, "Hello"), row(2, "c1", False, "Hi!"),
            row(3, "c1", True, "Where is my payslip", minutes_ago=1), row(4, "c2", True, "Other chat", minutes_ago=1),
            row(5, "c2", False, "Answer")]
    found, covered = web_memory.exchanges(rows, now=NOW)
    assert [e["user"] for e in found] == ["Hello"] and covered == 2      # read again from message 3 next time
    found, covered = web_memory.exchanges(rows, now=NOW + timedelta(minutes=30))
    assert [e["user"] for e in found] == ["Hello", "Where is my payslip", "Other chat"] and covered == 5
    assert web_memory.turn_text(found[1]) == "User: Where is my payslip"


def test_cards_and_files_in_replies_buttons_alone_are_left_out():
    card = {"contentType": "application/vnd.microsoft.card.adaptive",
            "content": {"type": "AdaptiveCard", "body": [{"type": "TextBlock", "text": "Ticket #77 Printer jam"}]}}
    rows = [row(1, "c1", True, ""), row(2, "c1", False, "ignored"),
            row(3, "c1", True, "Show my ticket"), row(4, "c1", False, "", attachments=[card, {"name": "report.xlsx"}])]
    found, _ = web_memory.exchanges(rows, now=NOW)
    assert len(found) == 1 and "Ticket #77 Printer jam" in found[0]["vira"][0] and "[file: report.xlsx]" in found[0]["vira"][0]


def test_secrets_are_never_stored():
    assert web_memory.storable("User: my laptop is slow\nVIRA: let's check it")
    for text in ("User: my password is Hunter2", "User: the OTP is 123456", "VIRA: account number 0123456789"):
        assert not web_memory.storable(text)


def test_vectors_pack_as_float32():
    v = [0.25, -1.5, 3.0]
    data = web_memory.pack(v)
    assert len(data) == 12 and web_memory.unpack(data) == v


def activity(channel="webchat", oid=A, owner=A, group=False):
    return SimpleNamespace(channel_id=channel, from_property=SimpleNamespace(aad_object_id=oid),
                           conversation=SimpleNamespace(id=f"web-{owner}-0a1b2c3d", is_group=group, conversation_type="personal"))


def test_only_the_signed_in_owner_of_a_web_chat():
    assert web_memory.web_user(activity()) == A
    assert web_memory.web_user(activity(oid=A.upper())) == A
    assert web_memory.web_user(activity(owner=B)) is None           # someone else's chat
    assert web_memory.web_user(activity(channel="msteams")) is None
    assert web_memory.web_user(activity(group=True)) is None
    assert web_memory.web_user(activity(oid=None)) is None


# ---------------------------------------------------------------- with the local database

def chat(oid):
    return f"web-{oid}-{uuid.uuid4().hex[:8]}"


def say(conversation, from_user, text, minutes_ago=30):
    import webchat_module
    a = {"type": "message", "id": uuid.uuid4().hex, "text": text}
    web_memory._db("INSERT INTO dbo.WebChatMessages (ConversationId, UserObjectId, ActivityId, FromUser, ActivityJson, CreatedDate) "
                   "VALUES (?, ?, ?, ?, ?, ?)", (conversation, webchat_module._owner_of(conversation), a["id"], from_user,
                                                 webchat_module._sealed(a), datetime.now() - timedelta(minutes=minutes_ago)))


def stored(oid):
    return web_memory._db("SELECT Kind, ConversationId, Text, Vector, Model, SourceId FROM dbo.WebChatMemory "
                          "WHERE UserObjectId = ? ORDER BY Id", (oid,), True)


def sync(oid, email):
    asyncio.run(web_memory.sync(oid, email))


def test_sync_backfills_encrypts_and_adds_only_new_exchanges(db):
    c = chat(A)
    say(c, True, "My laptop screen flickers", 90)
    say(c, False, "Raised ticket #48213 for the screen.", 89)
    say(c, True, "What is my password reset code", 80)
    say(c, False, "I can't see codes.", 79)
    sync(A, TEST_EMAILS[0])
    rows = stored(A)
    assert len(rows) == 1                                      # the password exchange isn't stored
    assert rows[0]["Kind"] == "turn" and rows[0]["ConversationId"] == c and rows[0]["Model"].startswith("stand-in")
    if os.getenv("CHATLOG_ENCRYPTION_KEY"):
        assert "flickers" not in rows[0]["Text"]               # encrypted at rest
    assert web_memory._open(rows[0]["Text"]).startswith("User: My laptop screen flickers\nVIRA: Raised ticket #48213")
    assert len(web_memory.unpack(rows[0]["Vector"])) == 512
    sync(A, TEST_EMAILS[0])
    assert len(stored(A)) == 1                                 # nothing twice
    say(c, True, "Is the screen ticket fixed?", 5)
    say(c, False, "It's still open.", 4)
    sync(A, TEST_EMAILS[0])
    assert [web_memory._open(r["Text"])[:27] for r in stored(A)] == ["User: My laptop screen flic", "User: Is the screen ticket "]


def test_chat_summaries_are_copied_and_follow_user_memory(db):
    import user_memory
    user = TEST_EMAILS[0]
    user_memory._add(user, "summary", "12 Dec 2026: The user asked about the VPN; VIRA raised ticket #5001.")
    sync(A, user)
    rows = stored(A)
    assert [r["Kind"] for r in rows] == ["summary"] and rows[0]["ConversationId"] is None
    web_memory._db("DELETE FROM UserMemory WHERE UserKey = ?", (user,))   # forgotten / trimmed in user_memory
    sync(A, user)
    assert stored(A) == []


def test_memory_off_adds_nothing_and_never_backfills_it(db):
    import user_memory
    user = TEST_EMAILS[0]
    c = chat(A)
    user_memory._set_enabled(user, False)
    web_memory.skip_ahead(A)                                   # what "turn memory off" does
    say(c, True, "Said while memory was off", 60)
    say(c, False, "Reply", 59)
    sync(A, user)
    assert stored(A) == []
    web_memory.skip_ahead(A)                                   # "turn memory on"
    user_memory._set_enabled(user, True)
    say(c, True, "Said after turning it on", 10)
    say(c, False, "Reply two", 9)
    sync(A, user)
    assert [web_memory._open(r["Text"]).split("\n")[0] for r in stored(A)] == ["User: Said after turning it on"]


def test_forget_controls_and_deleting_a_chat(db):
    user = TEST_EMAILS[0]
    c1, c2 = chat(A), chat(A)
    say(c1, True, "My laptop LT-0423 battery drains fast", 50)
    say(c1, False, "Battery report attached.", 49)
    say(c2, True, "Book the Lagos meeting room", 40)
    say(c2, False, "Booked.", 39)
    say(chat(B), True, "Someone else's laptop battery question", 30)
    say(chat(B), False, "Answered.", 29)
    sync(A, user)
    sync(B, TEST_EMAILS[1])
    assert len(stored(A)) == 2 and len(stored(B)) == 1
    assert web_memory.forget_matching(A, {"laptop", "battery"}) == 1
    assert len(stored(A)) == 1 and len(stored(B)) == 1        # the other person's rows are untouched
    web_memory.forget_chat(c2)
    assert stored(A) == []
    say(c1, True, "Another laptop message", 20)
    say(c1, False, "Ok.", 19)
    web_memory.forget_all(A)
    sync(A, user)
    assert stored(A) == [] and len(stored(B)) == 1            # forgotten chats aren't backfilled again
