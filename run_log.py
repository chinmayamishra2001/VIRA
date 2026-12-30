"""Keeps what the server prints in logs/vira.log as well, so a problem can be looked into afterwards (the console window only shows
it while it's open). Each line gets the time. The file is started anew at LOG_MAX_BYTES, keeping LOG_FILES older ones
(vira.log.1, vira.log.2, ...). The log holds what VIRA prints, which includes people's email addresses: it stays on the server, and
logs/ is not committed. LOG_DIR moves it. If VIRA can't write there, it uses the system temp folder, and failing that runs without a
log file: the log never stops VIRA starting."""
import os
import sys
import threading
from datetime import datetime

LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_FILES = 3


class _Tee:
    def __init__(self, stream, path, lock):
        self.stream, self.path, self.lock, self.start = stream, path, lock, True

    def write(self, text):
        try:
            self.stream.write(text)
        except Exception:
            pass
        if not text:
            return 0
        with self.lock:
            try:
                self._rotate()
                with open(self.path, "a", encoding="utf-8", errors="replace") as f:
                    for part in text.splitlines(keepends=True):
                        f.write((datetime.now().strftime("%Y-%m-%d %H:%M:%S ") if self.start else "") + part)
                        self.start = part.endswith("\n")
            except Exception:
                pass                                     # the log must never stop VIRA
        return len(text)

    def _rotate(self):
        if not os.path.exists(self.path) or os.path.getsize(self.path) < LOG_MAX_BYTES:
            return
        for n in range(LOG_FILES - 1, 0, -1):          # .2 becomes .3 (the oldest .3 is replaced), .1 becomes .2
            if os.path.exists(f"{self.path}.{n}"):
                os.replace(f"{self.path}.{n}", f"{self.path}.{n + 1}")
        os.replace(self.path, f"{self.path}.1")

    def flush(self):
        try:
            self.stream.flush()
        except Exception:
            pass

    def __getattr__(self, name):
        return getattr(self.stream, name)


def _writable_folder():
    """LOG_DIR, else logs/ next to VIRA, else the system temp folder: the first one VIRA can write to (None: none of them).
    In a container VIRA may not be allowed to create logs/ in its own folder, and the log must never stop VIRA starting."""
    import tempfile
    for folder in (os.getenv("LOG_DIR"), os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs"),
                   os.path.join(tempfile.gettempdir(), "vira-logs")):
        if not folder:
            continue
        try:
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, "vira.log"), "a", encoding="utf-8"):
                pass
            return folder
        except OSError as exc:
            print(f"[VIRA] Can't write the log file in {folder}: {exc}")
    return None


def start() -> str:
    """Call once, first thing. Returns the log's path, or a note that there is no log file (VIRA still starts)."""
    folder = _writable_folder()
    if not folder:
        return "none (no folder VIRA can write to; set LOG_DIR). Output still goes to the console."
    path, lock = os.path.join(folder, "vira.log"), threading.Lock()
    if not isinstance(sys.stdout, _Tee):
        sys.stdout = _Tee(sys.stdout, path, lock)
        sys.stderr = _Tee(sys.stderr, path, lock)
    return path
