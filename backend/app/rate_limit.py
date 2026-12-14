"""Thread-safe in-memory sliding-window rate limiter for API routes."""
from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable


class SlidingWindowRateLimiter:
    """Enforces per-key request budgets over a rolling time window."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}

    def allow(self, key: str, *, limit: int, window_s: float) -> tuple[bool, int]:
        """Record one attempt for ``key`` and return ``(allowed, retry_after_seconds)``."""
        if limit <= 0 or window_s <= 0:
            return True, 0
        now = self._clock()
        cutoff = now - window_s
        with self._lock:
            entries = self._buckets.get(key)
            if entries is None:
                entries = deque()
                self._buckets[key] = entries
            while entries and entries[0] <= cutoff:
                entries.popleft()
            if len(entries) >= limit:
                retry_after = max(1, int(window_s - (now - entries[0])) + 1)
                return False, retry_after
            entries.append(now)
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
