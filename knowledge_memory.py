import hashlib
import re
import time
from bounded_cache import BoundedDict

MEMORY_SECONDS = 3 * 3600
SHORT_REQUEST_WORDS = 25
REFERS_RE = re.compile(r"\b(this|that|these|those|above|it|answer|information|info|details|result|results|same|data)\b", re.I)
_memory = BoundedDict(2000)


def _personal(activity):
    conversation = getattr(activity, "conversation", None)
    return bool(conversation) and not getattr(conversation, "is_group", False) \
        and getattr(conversation, "conversation_type", "personal") == "personal"


def _owner(activity):
    return getattr(getattr(activity, "from_property", None), "aad_object_id", None)


def _clean_answer(text):
    text = re.sub(r"\s*\[S\d+(?:\s*,\s*S\d+)*\]", "", text or "")
    text = re.sub(r"(?m)^\s*_You could also ask:.*$", "", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def remember(activity, question, answer, results=None, data=None):
    """data: [{"name", "text"}] the chat tools showed with this answer (tickets, assets...), kept with it."""
    conversation_id = getattr(getattr(activity, "conversation", None), "id", None)
    if not _personal(activity) or not _owner(activity) or not conversation_id:
        return
    cited = set(re.findall(r"\bS\d+\b", answer or ""))
    if cited and results:
        used = [entry for entry in results if cited & set(entry.get("source_ids") or [])]
        results = used or results
    answer = _clean_answer(answer)
    if len(re.findall(r"\w+", answer)) < 8 and not data:
        _memory.pop(conversation_id, None)
        return
    passages = []
    for entry in (results or [])[:12]:
        snippet = str(entry.get("snippet") or "").strip()
        if not snippet:
            continue
        name = str((entry.get("files") or ["SharePoint file"])[0])
        name = re.sub(r"\s*\(.*$", "", name).strip() or "SharePoint file"
        passages.append({"name": name, "text": snippet})
    passages += [{"name": d["name"], "text": d["text"]} for d in (data or []) if d and d.get("text")]
    _memory[conversation_id] = {"owner": _owner(activity), "question": str(question or "").strip(), "answer": answer,
                                "passages": passages, "sharepoint": bool(results), "at": time.time()}


def recall(conversation_id, owner):
    entry = _memory.get(conversation_id)
    if not entry or entry["owner"] != owner or time.time() - entry["at"] > MEMORY_SECONDS:
        return None
    return entry


def is_short_request(text):
    words = len(re.findall(r"\w+", text or ""))
    numbers = len(re.findall(r"\d[\d,.]*", text or ""))
    return words < SHORT_REQUEST_WORDS and numbers < 2


def label(entry):
    return "the SharePoint information above" if entry and entry.get("sharepoint") else "my last answer"


def as_sources(entry):
    def item(name, text):
        return {"name": name, "text": text, "size": len(text), "sha256": hashlib.sha256(text.encode()).hexdigest()}
    name = "SharePoint answer" if entry.get("sharepoint") else "VIRA answer"
    sources = [item(name, f"Question: {entry['question']}\n\nAnswer:\n{entry['answer']}")]
    seen = set()
    for p in entry["passages"]:
        key = (p["name"], p["text"][:200])
        if key in seen:
            continue
        seen.add(key)
        sources.append(item(p["name"], p["text"]))
    return sources


def newer_than(entry, moment):
    return bool(entry) and entry["at"] > (moment or 0)
