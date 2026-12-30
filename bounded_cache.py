"""A dict with a size limit, for VIRA's in-memory caches (per conversation, per user, per file).

BoundedDict(maxsize) behaves like a normal dict; when a new key would make it larger than maxsize, the entries
used least recently (set or read with []) are dropped first. A long-running server then keeps the recent
conversations' decks, documents and set-ups without its memory growing for ever. Dropping an entry only means
VIRA reads or asks again: callers already handle a missing key (restarts clear these caches too).
"""
from collections import OrderedDict
from threading import RLock


class BoundedDict(OrderedDict):
    def __init__(self, maxsize: int, *args, **kwargs):
        self.maxsize = max(1, int(maxsize))
        self._lock = RLock()
        super().__init__(*args, **kwargs)

    def __setitem__(self, key, value):
        with self._lock:
            super().__setitem__(key, value)
            self.move_to_end(key)
            while len(self) > self.maxsize:
                try:
                    self.popitem(last=False)
                except KeyError:
                    break

    def __getitem__(self, key):
        with self._lock:
            value = super().__getitem__(key)
            self.move_to_end(key)
            return value

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def setdefault(self, key, default=None):
        with self._lock:
            if key in self:
                return self[key]
            self[key] = default
            return default

    def __reduce__(self):                      # copy / pickle keep the limit
        return (self.__class__, (self.maxsize, list(self.items())))

    def __repr__(self):
        return f"BoundedDict(maxsize={self.maxsize}, size={len(self)})"
