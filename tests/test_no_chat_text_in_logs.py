"""Guard: log lines (print / logging) never write chat text, questions, answers, prompts or mail subjects.
Fails when a print(f"...{query}...") style line comes back. Exceptions go in ALLOWED with the reason."""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
SKIP = {"venv", ".venv", "offline_packages", "devTools", "node_modules", "tests", "_backups", ".git"}
LOG_CALL = re.compile(r"\b(print|log(?:ger)?\.(?:debug|info|warning|error|exception)|logging\.(?:debug|info|warning|error))\(")
RISKY = re.compile(r"\{[^{}]*\b(query|question|reply|answer|prompt|user_text|user_message|user_input|transcript|"
                   r"meeting_subject|subject|bodyPreview|activity\.text|turn\.text|chat_text|message_text)\b[^{}]*\}")
ALLOWED = {
    ("approvals.py", "search_query"),          # a ticket number search ("SR-123"), not chat text
}


def _python_files():
    for path in ROOT.rglob("*.py"):
        if not SKIP.intersection(path.relative_to(ROOT).parts):
            yield path


def test_no_chat_text_in_log_lines():
    found = []
    for path in _python_files():
        for n, line in enumerate(path.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            if not LOG_CALL.search(line):
                continue
            for m in RISKY.finditer(line):
                if m.group(0).startswith("{len("):           # only the length, never the words
                    continue
                name = re.search(r"[A-Za-z_][\w.]*", m.group(0)[1:]).group(0)
                if (path.name, name) in ALLOWED or any((path.name, w) in ALLOWED for w in re.findall(r"\w+", m.group(0))):
                    continue
                found.append(f"{path.relative_to(ROOT)}:{n}: {line.strip()[:140]}")
    assert not found, "Log lines that can write chat text:\n" + "\n".join(found)
