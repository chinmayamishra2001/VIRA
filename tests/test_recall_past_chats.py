"""recall_past_chats (web_memory.py): ranking, memory off, who may search, and (with VIRA_DB_TESTS=1, local database)
end-to-end recall and isolation between two users."""
import asyncio
import math
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import embeddings
import user_memory
import web_memory
from conftest import TEST_EMAILS, TEST_OIDS

A, B = TEST_OIDS
NOW = datetime(2026, 12, 20, 12, 0)

# A stand-in for a real embedding model: words that mean the same land on the same axis, so related texts are close
# even when they share no word.
CONCEPTS = {"display": {"monitor", "screen", "display", "flickering", "flickers", "flicker"},
            "leave": {"leave", "holiday", "vacation", "off"},
            "network": {"vpn", "network", "connection", "wifi", "internet"},
            "printer": {"printer", "printing", "toner"}}


class Concepts:
    name = "concepts-test"
    min_similarity = 0.5

    async def embed(self, texts):
        out = []
        for text in texts:
            words = set(text.lower().replace("?", " ").replace(".", " ").split())
            v = [1.0 if words & group else 0.0 for group in CONCEPTS.values()] + [0.05]
            out.append(embeddings._unit(v))
        return out


@pytest.fixture
def concepts(monkeypatch):
    monkeypatch.setattr(embeddings, "provider", lambda: Concepts())
    embeddings._cache.clear()
    return Concepts()


def vec(text):
    return asyncio.run(Concepts().embed([text]))[0]


def test_ranking_finds_a_related_turn_a_keyword_match_misses():
    past = [{"Id": 1, "Text": "User: My monitor keeps flickering\nVIRA: Raised ticket #48213.", "CreatedDate": NOW - timedelta(days=9)},
            {"Id": 2, "Text": "User: Book my leave for Friday\nVIRA: Done.", "CreatedDate": NOW - timedelta(days=1)},
            {"Id": 3, "Text": "User: Printer on floor 3 is out of toner\nVIRA: Ticket raised.", "CreatedDate": NOW - timedelta(days=2)}]
    query = "is that display problem fixed yet"
    as_summaries = [dict(p, CreatedAt=p["CreatedDate"]) for p in past]
    assert user_memory._relevant(query, as_summaries) == []   # no shared words: the keyword match finds nothing
    rows = [dict(p, vector=vec(p["Text"])) for p in past]
    best = web_memory.rank(vec(query), rows, NOW, threshold=Concepts.min_similarity)
    assert [r["Id"] for r in best] == [1]


def test_recency_breaks_ties_and_never_lifts_an_unrelated_turn():
    rows = [{"Id": 1, "vector": vec("vpn drops"), "CreatedDate": NOW - timedelta(days=60)},
            {"Id": 2, "vector": vec("network connection drops"), "CreatedDate": NOW - timedelta(days=2)},
            {"Id": 3, "vector": vec("book leave"), "CreatedDate": NOW}]
    best = web_memory.rank(vec("the vpn issue"), rows, NOW, threshold=Concepts.min_similarity)
    assert [r["Id"] for r in best] == [2, 1]
    assert best[0]["score"] == pytest.approx(0.7 * embeddings.cosine(vec("the vpn issue"), rows[1]["vector"])
                                             + 0.3 * 0.5 ** (2 / 30), abs=1e-3)


def test_top_five_at_most():
    rows = [{"Id": i, "vector": vec("printer jam"), "CreatedDate": NOW - timedelta(days=i)} for i in range(1, 9)]
    assert [r["Id"] for r in web_memory.rank(vec("printer"), rows, NOW)] == [1, 2, 3, 4, 5]


def turn_for(oid=A, owner=A, channel="webchat", verified=True, email=TEST_EMAILS[0]):
    activity = SimpleNamespace(channel_id=channel, from_property=SimpleNamespace(aad_object_id=oid),
                               conversation=SimpleNamespace(id=f"web-{owner}-{uuid.uuid4().hex[:8]}", is_group=False,
                                                            conversation_type="personal"))
    return SimpleNamespace(context=SimpleNamespace(activity=activity), current_user_email=email, mailbox_ok=verified)


def test_memory_off_returns_nothing(monkeypatch):
    asked = []
    monkeypatch.setattr(user_memory, "enabled", lambda user: asked.append(user) or False)
    monkeypatch.setattr(web_memory, "sync", lambda *a: pytest.fail("no indexing when memory is off"))
    monkeypatch.setattr(web_memory, "recall", lambda *a: pytest.fail("no search when memory is off"))
    result = asyncio.run(web_memory.handle_recall_past_chats(turn_for(), {"query": "the vpn ticket"}))
    assert result == {"memory": "off"} and asked == [TEST_EMAILS[0]]


@pytest.mark.parametrize("turn", [turn_for(channel="msteams"), turn_for(owner=B), turn_for(verified=False),
                                  turn_for(oid=None)])
def test_only_the_verified_owner_in_their_web_chat(monkeypatch, turn):
    monkeypatch.setattr(web_memory, "recall", lambda *a: pytest.fail("must not search"))
    result = asyncio.run(web_memory.handle_recall_past_chats(turn, {"query": "the vpn ticket"}))
    assert result["status"] == "Unavailable"


def test_registered_as_a_chat_tool_not_search_or_identity():
    import ast
    from pathlib import Path
    tree = ast.parse((Path(__file__).resolve().parent.parent / "app.py").read_text(encoding="utf-8"))
    values = {t.id: node.value for node in tree.body if isinstance(node, ast.Assign) for t in node.targets
              if isinstance(t, ast.Name)}
    handlers = {k.value: ast.unparse(v) for k, v in zip(values["TOOL_HANDLERS"].keys, values["TOOL_HANDLERS"].values)}
    assert handlers["recall_past_chats"] == "web_memory.handle_recall_past_chats"
    assert "recall_past_chats" not in ast.literal_eval(values["SEARCH_TOOLS"])
    assert "recall_past_chats" not in ast.literal_eval(values["IDENTITY_TOOLS"])
    import prompts
    assert "recall_past_chats(query) — search THIS user's earlier conversations" in prompts.BASE_SYSTEM_PROMPT


# ---------------------------------------------------------------- with the local database

def say(conversation, from_user, text, minutes_ago=30):
    import webchat_module
    a = {"type": "message", "id": uuid.uuid4().hex, "text": text}
    web_memory._db("INSERT INTO dbo.WebChatMessages (ConversationId, UserObjectId, ActivityId, FromUser, ActivityJson, CreatedDate) "
                   "VALUES (?, ?, ?, ?, ?, ?)", (conversation, webchat_module._owner_of(conversation), a["id"], from_user,
                                                 webchat_module._sealed(a), datetime.now() - timedelta(minutes=minutes_ago)))


def chat(oid):
    return f"web-{oid}-{uuid.uuid4().hex[:8]}"


def test_recall_end_to_end_and_isolation_between_two_users(db, concepts):
    a1, a2, b1 = chat(A), chat(A), chat(B)
    say(a1, True, "My monitor keeps flickering", 3000)
    say(a1, False, "I raised ticket #48213 for your screen.", 2999)
    say(a2, True, "Book my leave for Friday", 2000)
    say(a2, False, "Your leave request is in.", 1999)
    say(b1, True, "My screen is flickering too", 1000)           # the other user, same topic
    say(b1, False, "I raised ticket #99999 for you.", 999)

    now_a = turn_for(oid=A, owner=A, email=TEST_EMAILS[0])
    found = asyncio.run(web_memory.handle_recall_past_chats(now_a, {"query": "is that display problem fixed"}))
    assert [f["text"] for f in found] == ["User: My monitor keeps flickering\nVIRA: I raised ticket #48213 for your screen."]
    assert found[0]["chat"] == "My monitor keeps flickering" and found[0]["when"] == f"{datetime.now() - timedelta(minutes=3000):%d %b %Y}"
    assert "#99999" not in str(found)

    now_b = turn_for(oid=B, owner=B, email=TEST_EMAILS[1])
    found_b = asyncio.run(web_memory.handle_recall_past_chats(now_b, {"query": "the display problem"}))
    assert [f["text"] for f in found_b] == ["User: My screen is flickering too\nVIRA: I raised ticket #99999 for you."]
    rows = web_memory._db("SELECT UserObjectId, ConversationId FROM dbo.WebChatMemory WHERE UserObjectId IN (?, ?)", (A, B), True)
    assert all(r["ConversationId"].startswith(f"web-{r['UserObjectId']}-") for r in rows)   # every row under its owner

    # B asking from inside A's chat (a forged conversation) gets nothing
    forged = turn_for(oid=B, owner=A, email=TEST_EMAILS[1])
    assert asyncio.run(web_memory.handle_recall_past_chats(forged, {"query": "display"}))["status"] == "Unavailable"

    # nothing close enough: an empty list, not the newest chats
    assert asyncio.run(web_memory.handle_recall_past_chats(now_a, {"query": "printer toner"})) == []


def test_the_current_chat_is_not_returned(db, concepts):
    a1 = chat(A)
    say(a1, True, "My monitor keeps flickering", 60)
    say(a1, False, "Ticket raised.", 59)
    turn = turn_for(oid=A, owner=A)
    turn.context.activity.conversation.id = a1
    assert asyncio.run(web_memory.handle_recall_past_chats(turn, {"query": "the display issue"})) == []


def test_memory_off_in_the_database(db, concepts):
    a1 = chat(A)
    say(a1, True, "My monitor keeps flickering", 60)
    say(a1, False, "Ticket raised.", 59)
    user_memory._set_enabled(TEST_EMAILS[0], False)
    assert asyncio.run(web_memory.handle_recall_past_chats(turn_for(), {"query": "display"})) == {"memory": "off"}
    assert web_memory._db("SELECT COUNT(*) AS n FROM dbo.WebChatMemory WHERE UserObjectId = ?", (A,), True)[0]["n"] == 0


def test_recall_with_the_local_model(db, monkeypatch):
    folder = embeddings._model_dir()
    model = embeddings._local_model(folder) if all((folder / f).is_file() for f in embeddings.LOCAL_FILES) else None
    if model is None:
        pytest.skip("the local model isn't downloaded (python embeddings.py download)")
    monkeypatch.setattr(embeddings, "provider", lambda: model)
    embeddings._cache.clear()
    a1, a2, a3 = chat(A), chat(A), chat(A)
    say(a1, True, "My monitor keeps flickering", 3000)
    say(a1, False, "I raised ticket #48213 for your screen.", 2999)
    say(a2, True, "Book my holiday for Friday", 2000)
    say(a2, False, "Your leave request is in.", 1999)
    say(a3, True, "Remind managers to submit Q1 budgets", 1000)
    say(a3, False, "Memo drafted.", 999)
    turn = turn_for(oid=A, owner=A)
    found = asyncio.run(web_memory.handle_recall_past_chats(turn, {"query": "is that display problem fixed yet"}))
    assert [f["chat"] for f in found] == ["My monitor keeps flickering"]
    found = asyncio.run(web_memory.handle_recall_past_chats(turn, {"query": "the time off I asked for"}))
    assert [f["chat"] for f in found] == ["Book my holiday for Friday"]
    rows = web_memory._db("SELECT Model, Vector FROM dbo.WebChatMemory WHERE UserObjectId = ?", (A,), True)
    assert {r["Model"] for r in rows} == {model.name} and all(len(web_memory.unpack(r["Vector"])) == 384 for r in rows)
