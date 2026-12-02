"""Slow down password guessing.

Failed attempts are counted per (username, client address) and per client
address, in a sliding window. Counting per username *and* address means
someone guessing from their own PC can't lock the boss out of hers.

In-memory and per-process: enough for this app (one process), and limits
reset when the app restarts.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable


class LoginLimiter:
    def __init__(self, per_user: int = 5, per_address: int = 20, window: float = 15 * 60,
                 clock: Callable[[], float] = time.monotonic, max_keys: int = 10_000):
        self.per_user, self.per_address, self.window = per_user, per_address, window
        self.clock, self.max_keys = clock, max_keys
        self._failures: dict[tuple, deque[float]] = {}

    def _keys(self, username: str, address: str) -> list[tuple[tuple, int]]:
        return [(("user", username.strip().lower(), address), self.per_user),
                (("address", address), self.per_address)]

    def _recent(self, key: tuple) -> deque[float]:
        q = self._failures.get(key)
        if q is None:
            return deque()
        cutoff = self.clock() - self.window
        while q and q[0] <= cutoff:
            q.popleft()
        if not q:
            del self._failures[key]
        return q

    def retry_after(self, username: str, address: str) -> float | None:
        """Seconds to wait before trying again, or None if allowed now."""
        waits = []
        for key, limit in self._keys(username, address):
            q = self._recent(key)
            if len(q) >= limit:
                waits.append(q[len(q) - limit] + self.window - self.clock())
        return max(waits) if waits else None

    def failed(self, username: str, address: str) -> None:
        now = self.clock()
        if len(self._failures) >= self.max_keys:  # bound memory: forget the stalest entries
            for key in sorted(self._failures, key=lambda k: self._failures[k][-1])[: self.max_keys // 10]:
                del self._failures[key]
        for key, _ in self._keys(username, address):
            self._failures.setdefault(key, deque()).append(now)

    def succeeded(self, username: str, address: str) -> None:
        self._failures.pop(self._keys(username, address)[0][0], None)
