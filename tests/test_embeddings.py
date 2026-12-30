"""embeddings.py: vector shape, batching, the SHA-256 cache and the local stand-in (no network: HTTP is mocked)."""
import asyncio
import json
import math

import aiohttp
import pytest

import embeddings


class FakeResponse:
    def __init__(self, status, payload):
        self.status, self.payload = status, payload

    async def json(self):
        return self.payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    """Stands in for aiohttp.ClientSession: records each request, answers like the Azure OpenAI embeddings API."""
    calls = []
    fail_next = 0
    dims = 8

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, url, json=None, headers=None):
        FakeSession.calls.append({"url": url, "body": json, "headers": headers})
        if FakeSession.fail_next:
            FakeSession.fail_next -= 1
            return FakeResponse(500, {})
        data = [{"index": i, "embedding": [float(len(t) + 1)] + [1.0] * (FakeSession.dims - 1)}
                for i, t in enumerate(json["input"])]
        return FakeResponse(200, {"data": list(reversed(data))})    # out of order on purpose: sorted by index


@pytest.fixture
def azure(monkeypatch):
    FakeSession.calls, FakeSession.fail_next = [], 0
    monkeypatch.setattr(aiohttp, "ClientSession", FakeSession)
    monkeypatch.setattr(embeddings, "_settings", lambda: {"endpoint": "https://example.test", "key": "test-key",
                                                          "deployment": "embed-small", "dims": 8})
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda seconds: real_sleep(0))   # no 2-second pause before the retry
    embeddings._cache.clear()
    return FakeSession


def run(coro):
    return asyncio.run(coro)


def test_shape_one_unit_vector_per_text_in_order(azure):
    texts = ["printer jam", "vpn drops", "a"]
    vectors = run(embeddings.embed(texts))
    assert len(vectors) == 3
    assert all(len(v) == 8 for v in vectors)
    assert all(abs(math.sqrt(sum(x * x for x in v)) - 1) < 1e-9 for v in vectors)
    first = [v[0] for v in vectors]                    # length + 1, normalised: order kept
    assert first[0] > first[2] and first[1] > first[2]
    call = azure.calls[0]
    assert call["url"].startswith("https://example.test/openai/deployments/embed-small/embeddings?api-version=")
    assert call["body"] == {"input": texts, "dimensions": 8}
    assert call["headers"] == {"api-key": "test-key"}


def test_cache_hit_sends_nothing_again(azure):
    run(embeddings.embed(["the printer on floor 3", "laptop LT-0423"]))
    assert len(azure.calls) == 1
    again = run(embeddings.embed(["laptop LT-0423", "the printer on floor 3"]))
    assert len(azure.calls) == 1                       # both cached
    run(embeddings.embed(["laptop LT-0423", "something new"]))
    assert len(azure.calls) == 2 and azure.calls[1]["body"]["input"] == ["something new"]
    assert len(again) == 2


def test_duplicates_in_one_call_are_sent_once(azure):
    vectors = run(embeddings.embed(["same", "same", "other"]))
    assert azure.calls[0]["body"]["input"] == ["same", "other"]
    assert vectors[0] == vectors[1]


def test_batches(azure):
    texts = [f"text {i}" for i in range(embeddings.BATCH_SIZE + 6)]
    vectors = run(embeddings.embed(texts))
    assert len(vectors) == len(texts)
    assert [len(c["body"]["input"]) for c in azure.calls] == [embeddings.BATCH_SIZE, 6]


def test_a_failed_batch_is_retried_once(azure):
    azure.fail_next = 1
    assert len(run(embeddings.embed(["retry me"]))) == 1
    assert len(azure.calls) == 2
    azure.fail_next = 2
    with pytest.raises(embeddings.EmbeddingError):
        run(embeddings.embed(["fails twice"]))


def test_stand_in_when_not_configured(monkeypatch, tmp_path):
    monkeypatch.setattr(embeddings, "_settings", lambda: {"endpoint": "", "key": "", "deployment": "", "dims": 0,
                                                          "model_dir": str(tmp_path)})     # no local model there
    monkeypatch.setattr(aiohttp, "ClientSession", None)         # any network use would fail
    assert isinstance(embeddings.provider(), embeddings.StandIn)
    a, b, c = run(embeddings.embed(["my printer is jammed again", "the printer jammed", "salary payslip for March"]))
    assert len(a) == embeddings.STAND_IN_DIMS
    assert embeddings.cosine(a, b) > embeddings.StandIn.min_similarity > embeddings.cosine(a, c)


def test_cosine():
    assert embeddings.cosine([1, 0], [1, 0]) == pytest.approx(1)
    assert embeddings.cosine([1, 0], [0, 1]) == pytest.approx(0)
    assert embeddings.cosine([1, 0], [-1, 0]) == pytest.approx(-1)
    assert embeddings.cosine([], [1]) == 0 and embeddings.cosine([1, 2], [1]) == 0 and embeddings.cosine([0, 0], [1, 1]) == 0


# ---------------------------------------------------------------- the local model (bge-small on this server)

def tiny_tokenizer(tmp_path):
    vocab = {w: i for i, w in enumerate(["[PAD]", "[UNK]", "[CLS]", "[SEP]", "my", "lap", "##top", "won", "'", "t", "start",
                                         "!", "cafe", "resume", "#", "48", "##21", "##3"])}
    (tmp_path / "tokenizer.json").write_text(json.dumps({"model": {"type": "WordPiece", "vocab": vocab, "unk_token": "[UNK]",
                                                                   "continuing_subword_prefix": "##", "max_input_chars_per_word": 100}}),
                                             encoding="utf-8")
    return embeddings.WordPiece(tmp_path / "tokenizer.json"), vocab


def test_wordpiece_lowercases_strips_accents_and_splits(tmp_path):
    tok, v = tiny_tokenizer(tmp_path)
    assert tok.encode("My LAPTOP won't start!") == [v["[CLS]"], v["my"], v["lap"], v["##top"], v["won"], v["'"], v["t"], v["start"],
                                                    v["!"], v["[SEP]"]]
    assert tok.encode("Café Résumé #48213 zebra") == [v["[CLS]"], v["cafe"], v["resume"], v["#"], v["48"], v["##21"], v["##3"],
                                                      v["[UNK]"], v["[SEP]"]]
    assert len(tok.encode("my " * 1000, max_tokens=16)) == 16


def test_falls_back_to_the_word_stand_in_without_model_files(monkeypatch, tmp_path):
    monkeypatch.setattr(embeddings, "_settings", lambda: {"endpoint": "", "key": "", "deployment": "", "dims": 0,
                                                          "model_dir": str(tmp_path)})
    (tmp_path / "tokenizer.json").write_text("{}", encoding="utf-8")       # only some of the files
    assert isinstance(embeddings.provider(), embeddings.StandIn)


def test_azure_wins_over_the_local_model(monkeypatch):
    monkeypatch.setattr(embeddings, "_settings", lambda: {"endpoint": "https://example.test", "key": "k", "deployment": "d",
                                                          "dims": 0, "model_dir": ""})
    assert isinstance(embeddings.provider(), embeddings.AzureOpenAI)


@pytest.fixture
def local_model():
    folder = embeddings._model_dir()
    if not all((folder / f).is_file() for f in embeddings.LOCAL_FILES):
        pytest.skip("the local model isn't downloaded (python embeddings.py download)")
    model = embeddings._local_model(folder)
    if model is None:
        pytest.skip("onnxruntime can't load the local model here")
    embeddings._cache.clear()
    return model


def test_local_model_matches_meaning_not_words(local_model):
    query = "is that display problem fixed yet"
    past = ["User: My monitor keeps flickering\nVIRA: I raised ticket #48213 for your screen.",
            "User: Book my holiday for Friday\nVIRA: Your leave request is in.",
            "User: Remind managers to submit Q1 budgets\nVIRA: Memo drafted."]
    q, *rows = run(embeddings.embed([query] + past, local_model))
    assert len(q) == 384 and abs(math.sqrt(sum(x * x for x in q)) - 1) < 1e-6
    scores = [embeddings.cosine(q, r) for r in rows]
    assert scores[0] > local_model.min_similarity > max(scores[1:])
