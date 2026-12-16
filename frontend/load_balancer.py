"""Independent round-robin selection for each frontend service pool."""

import os
from threading import Lock


class RoundRobin:
    def __init__(self, replicas):
        self._replicas = tuple(replicas)
        if not self._replicas:
            raise ValueError("At least one replica is required")
        self._index = 0
        self._lock = Lock()

    @classmethod
    def from_env(cls, service, default_url):
        urls = os.getenv(f"{service}_REPLICAS", "").split(",")
        replicas = [url.strip().rstrip("/") for url in urls if url.strip()]
        if not replicas:
            legacy = os.getenv(f"{service}_URL", "").strip()
            replicas = [(legacy or default_url).rstrip("/")]
        return cls(replicas)

    def select(self):
        # Release the lock before the caller starts its HTTP request.
        with self._lock:
            replica = self._replicas[self._index]
            self._index = (self._index + 1) % len(self._replicas)
            return replica
