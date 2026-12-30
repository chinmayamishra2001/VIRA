"""Text embeddings for "recall past chats" (web_memory.py): embed(texts) -> one vector per text, cosine(a, b).

Providers
- Azure OpenAI (AZURE_OPENAI_EMBED_ENDPOINT, _KEY, _DEPLOYMENT in .env, read through config.py; EMBED_DIMS optional):
  a cheap embedding model, never Claude. Texts go in batches of BATCH_SIZE; a failed batch is retried once.
- The local model, when Azure OpenAI isn't configured: bge-small-en-v1.5 (quantized, ~35 MB) run on this server with
  onnxruntime. It matches by meaning ("display problem" finds "my monitor keeps flickering"); chat text never leaves the
  server and it costs nothing. Get it once with: python embeddings.py download (into EMBED_MODEL_DIR).
- The word stand-in, when neither is there (no model files, or onnxruntime missing): hashed words and word pieces. It
  finds past chats that share words with the question (also partly: "printer" / "printing"), not ones that only mean the same.

Every vector is cached in memory by the SHA-256 of the provider and text, so the same text is embedded once per process.
Texts are never logged.
"""
import asyncio
import hashlib
import json
import math
import re
import sys
import unicodedata
from collections import OrderedDict
from pathlib import Path

BATCH_SIZE = 64
CACHE_SIZE = 5000
MAX_CHARS = 8000                       # longer texts are cut (the models take ~8k tokens)
STAND_IN_DIMS = 512
LOCAL_MODEL = "bge-small-en-v1.5"
LOCAL_FILES = {"model_quantized.onnx": "onnx/model_quantized.onnx", "tokenizer.json": "tokenizer.json", "config.json": "config.json"}
LOCAL_SOURCE = "https://huggingface.co/Xenova/bge-small-en-v1.5/resolve/main/"
LOCAL_MAX_TOKENS = 512
LOCAL_BATCH = 16
LOCAL_THREADS = 2                      # cores the model may use per batch (the rest stay free for VIRA)
API_VERSION = "2024-02-01"
TIMEOUT_SECONDS = 30

_cache = OrderedDict()                 # sha256(provider name + text) -> vector


def _settings() -> dict:
    import config
    return {"endpoint": (config.AZURE_OPENAI_EMBED_ENDPOINT or "").rstrip("/"), "key": config.AZURE_OPENAI_EMBED_KEY or "",
            "deployment": config.AZURE_OPENAI_EMBED_DEPLOYMENT or "", "dims": int(config.EMBED_DIMS or 0),
            "model_dir": getattr(config, "EMBED_MODEL_DIR", "") or ""}


def _model_dir(configured: str = "") -> Path:
    return Path(configured) if configured else Path(__file__).resolve().parent / "models" / LOCAL_MODEL


class WordPiece:
    """The BERT uncased tokenizer (what bge-small uses), from its tokenizer.json: clean, lowercase, strip accents, split
    on spaces and punctuation, then the longest pieces from the vocabulary."""

    def __init__(self, tokenizer_json: Path):
        data = json.loads(Path(tokenizer_json).read_text(encoding="utf-8"))
        model = data["model"]
        self.vocab = model["vocab"]
        self.unk, self.prefix = model.get("unk_token", "[UNK]"), model.get("continuing_subword_prefix", "##")
        self.max_chars = model.get("max_input_chars_per_word", 100)
        self.cls, self.sep, self.unk_id = self.vocab["[CLS]"], self.vocab["[SEP]"], self.vocab[self.unk]

    @staticmethod
    def _punct(ch):
        cp = ord(ch)
        return 33 <= cp <= 47 or 58 <= cp <= 64 or 91 <= cp <= 96 or 123 <= cp <= 126 or unicodedata.category(ch).startswith("P")

    @staticmethod
    def _cjk(cp):
        return (0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF or 0x20000 <= cp <= 0x2A6DF or 0x2A700 <= cp <= 0x2B73F
                or 0x2B740 <= cp <= 0x2B81F or 0x2B820 <= cp <= 0x2CEAF or 0xF900 <= cp <= 0xFAFF or 0x2F800 <= cp <= 0x2FA1F)

    def _words(self, text):
        out = []
        for ch in text:
            cp = ord(ch)
            if cp == 0 or cp == 0xFFFD or (unicodedata.category(ch).startswith("C") and ch not in "\t\n\r"):
                continue
            if ch in " \t\n\r" or unicodedata.category(ch) == "Zs":
                out.append(" ")
            elif self._cjk(cp):
                out.append(f" {ch} ")
            else:
                out.append(ch)
        text = unicodedata.normalize("NFD", "".join(out).lower())
        text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn")
        words = []
        for word in text.split():
            piece = ""
            for ch in word:
                if self._punct(ch):
                    if piece:
                        words.append(piece)
                    words.append(ch)
                    piece = ""
                else:
                    piece += ch
            if piece:
                words.append(piece)
        return words

    def encode(self, text, max_tokens=LOCAL_MAX_TOKENS):
        ids = []
        for word in self._words(text):
            if len(word) > self.max_chars:
                ids.append(self.unk_id)
                continue
            start, pieces = 0, []
            while start < len(word):
                end, found = len(word), None
                while start < end:
                    sub = (self.prefix if start else "") + word[start:end]
                    if sub in self.vocab:
                        found = self.vocab[sub]
                        break
                    end -= 1
                if found is None:
                    pieces = [self.unk_id]
                    break
                pieces.append(found)
                start = end
            ids += pieces
            if len(ids) >= max_tokens - 2:
                break
        return [self.cls] + ids[:max_tokens - 2] + [self.sep]


class LocalModel:
    """bge-small-en-v1.5 on this server (onnxruntime, CPU): 384 numbers per text, from the [CLS] token, normalised."""
    min_similarity = 0.65              # measured: texts about the same thing ~0.72-0.79, unrelated ones up to ~0.61

    def __init__(self, folder: Path):
        import onnxruntime
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = LOCAL_THREADS
        options.inter_op_num_threads = 1
        self.session = onnxruntime.InferenceSession(str(folder / "model_quantized.onnx"), options, providers=["CPUExecutionProvider"])
        self.inputs = {i.name for i in self.session.get_inputs()}
        self.tokenizer = WordPiece(folder / "tokenizer.json")
        self.name = f"local:{LOCAL_MODEL}-q"

    def _run(self, texts):
        import numpy as np
        out = []
        for start in range(0, len(texts), LOCAL_BATCH):
            encoded = [self.tokenizer.encode(t) for t in texts[start:start + LOCAL_BATCH]]
            width = max(len(e) for e in encoded)
            ids = np.zeros((len(encoded), width), dtype=np.int64)
            mask = np.zeros((len(encoded), width), dtype=np.int64)
            for row, e in enumerate(encoded):
                ids[row, :len(e)] = e
                mask[row, :len(e)] = 1
            feed = {"input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)}
            hidden = self.session.run(None, {k: v for k, v in feed.items() if k in self.inputs})[0]
            out += [_unit(v.astype(float).tolist()) for v in hidden[:, 0, :]]
        return out

    async def embed(self, texts: list) -> list:
        return await asyncio.to_thread(self._run, texts)


_local = {}                            # folder -> LocalModel (loaded once), or None when it can't be used


def _local_model(folder: Path):
    key = str(folder)
    if key not in _local:
        try:
            _local[key] = LocalModel(folder) if all((folder / f).is_file() for f in LOCAL_FILES) else None
            if _local[key] is None:
                print(f"[Embeddings] No local model in {folder}: run 'python embeddings.py download'. Using the word stand-in.")
        except Exception as ex:                       # onnxruntime missing or the files damaged
            print(f"[Embeddings] The local model can't be loaded ({type(ex).__name__}: {ex}). Using the word stand-in.")
            _local[key] = None
    return _local[key]


def download(folder: Path = None) -> Path:
    """Fetch the local model files (public, ~35 MB) into the model folder."""
    import urllib.request
    folder = folder or _model_dir(_settings()["model_dir"])
    folder.mkdir(parents=True, exist_ok=True)
    for name, remote in LOCAL_FILES.items():
        target = folder / name
        if target.is_file() and target.stat().st_size > 0:
            continue
        print(f"Downloading {name}…")
        part = target.with_suffix(target.suffix + ".part")
        urllib.request.urlretrieve(LOCAL_SOURCE + remote, part)
        part.replace(target)
    return folder


class StandIn:
    """Free local embeddings: words and 3-letter pieces of words, hashed into STAND_IN_DIMS numbers."""
    min_similarity = 0.18              # below this, a past chat isn't about the same thing

    def __init__(self, dims: int = STAND_IN_DIMS):
        self.dims = dims
        self.name = f"stand-in-{dims}"

    def _vector(self, text: str) -> list:
        v = [0.0] * self.dims
        for word in re.findall(r"[a-z0-9#]+", text.lower()):
            features = [("w", word, 1.0)]
            padded = f"<{word}>"
            features += [("g", padded[i:i + 3], 0.35) for i in range(len(padded) - 2)] if len(word) > 3 else []
            for kind, feature, weight in features:
                h = int.from_bytes(hashlib.sha256(f"{kind}:{feature}".encode()).digest()[:8], "big")
                v[h % self.dims] += weight if (h >> 32) & 1 else -weight
        return _unit(v)

    async def embed(self, texts: list) -> list:
        return [self._vector(t) for t in texts]


class AzureOpenAI:
    """An Azure OpenAI embedding deployment (REST: /openai/deployments/<name>/embeddings)."""
    min_similarity = 0.30

    def __init__(self, endpoint: str, key: str, deployment: str, dims: int = 0):
        self.endpoint, self.key, self.deployment, self.dims = endpoint, key, deployment, dims
        self.name = f"azure:{deployment}:{dims or 'native'}"

    async def _post(self, session, batch: list) -> list:
        body = {"input": batch}
        if self.dims:
            body["dimensions"] = self.dims
        url = f"{self.endpoint}/openai/deployments/{self.deployment}/embeddings?api-version={API_VERSION}"
        async with session.post(url, json=body, headers={"api-key": self.key}) as response:
            if response.status != 200:
                raise EmbeddingError(f"HTTP {response.status}")
            data = await response.json()
        items = sorted(data.get("data") or [], key=lambda d: d.get("index", 0))
        if len(items) != len(batch):
            raise EmbeddingError(f"{len(items)} vectors for {len(batch)} texts")
        return [_unit([float(x) for x in item["embedding"]]) for item in items]

    async def embed(self, texts: list) -> list:
        import aiohttp
        out = []
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_SECONDS)) as session:
            for start in range(0, len(texts), BATCH_SIZE):
                batch = texts[start:start + BATCH_SIZE]
                try:
                    out += await self._post(session, batch)
                except Exception as ex:             # once more after a pause (rate limit, a dropped connection)
                    print(f"[Embeddings] Batch of {len(batch)} failed ({type(ex).__name__}: {ex}); retrying once")
                    await asyncio.sleep(2)
                    out += await self._post(session, batch)
        return out


class EmbeddingError(Exception):
    pass


def provider():
    """Azure OpenAI when it's configured, otherwise the local model, otherwise the word stand-in."""
    s = _settings()
    if s["endpoint"] and s["key"] and s["deployment"]:
        return AzureOpenAI(s["endpoint"], s["key"], s["deployment"], s["dims"])
    return _local_model(_model_dir(s["model_dir"])) or StandIn()


def _unit(v: list) -> list:
    norm = math.sqrt(sum(x * x for x in v))
    return [x / norm for x in v] if norm else v


def _key(name: str, text: str) -> str:
    return hashlib.sha256(f"{name}\n{text}".encode("utf-8")).hexdigest()


async def embed(texts: list, using=None) -> list:
    """One vector (a list of floats, length 1) per text, in order. Cached texts aren't sent again; the rest go in batches."""
    using = using or provider()
    texts = [str(t or "")[:MAX_CHARS] for t in texts]
    keys = [_key(using.name, t) for t in texts]
    found = {k: _cache[k] for k in keys if k in _cache}
    missing = list(dict.fromkeys(k for k in keys if k not in found))
    if missing:
        wanted = dict(zip(keys, texts))
        vectors = await using.embed([wanted[k] for k in missing])
        if len(vectors) != len(missing):
            raise EmbeddingError(f"{len(vectors)} vectors for {len(missing)} texts")
        found.update(zip(missing, vectors))
    for k in dict.fromkeys(keys):                    # most recently used last; the oldest go first
        _cache[k] = found[k]
        _cache.move_to_end(k)
    while len(_cache) > CACHE_SIZE:
        _cache.popitem(last=False)
    return [found[k] for k in keys]


def cosine(a, b) -> float:
    """Cosine similarity of two vectors (-1..1); 0 when either is empty or the sizes differ."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


if __name__ == "__main__":
    if sys.argv[1:] == ["download"]:
        print(f"The local embedding model is in {download()}")
    else:
        print("Usage: python embeddings.py download")
