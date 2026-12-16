"""Process-local cache for successful book information responses."""

import os
from threading import Lock


class BookCache:
    def __init__(self):
        self.enabled = os.getenv("CACHE_ENABLED", "true").strip().lower() in (
            "true", "1", "yes", "on"
        )
        self._lock = Lock()
        self._entries = {}
        self._generations = {}
        self._stats = {"hits": 0, "misses": 0, "invalidations": 0}

    def lookup(self, item_id):
        """Read the JSON bytes and generation together before contacting Catalog."""
        if not self.enabled:
            return None, None

        with self._lock:
            data = self._entries.get(item_id)
            generation = self._generations.get(item_id, 0)
            if data is None:
                self._stats["misses"] += 1
                event = "MISS"
            else:
                self._stats["hits"] += 1
                event = "HIT"
        print(f"[FRONTEND] CACHE {event} book {item_id}", flush=True)
        return data, generation

    def store(self, item_id, data, generation):
        if not self.enabled:
            return

        with self._lock:
            if generation != self._generations.get(item_id, 0):
                return
            self._entries[item_id] = data
        print(f"[FRONTEND] CACHE STORE book {item_id}", flush=True)

    def invalidate(self, item_id):
        if not self.enabled:
            return

        with self._lock:
            self._entries.pop(item_id, None)
            # Even an empty entry may have a request in flight.
            self._generations[item_id] = self._generations.get(item_id, 0) + 1
            self._stats["invalidations"] += 1
        print(f"[FRONTEND] CACHE INVALIDATE book {item_id}", flush=True)

    def stats(self):
        with self._lock:
            return self._stats.copy()
