"""In-process sliding-window rate limiting (high-load / abuse protection).

Spec §9.1 calls for "strict rate-limiting", and §5 permits IPs only for
*transient* rate-limiting. This keeps counters **in memory** (never in the DB,
never logged), keyed by account id and by client IP, so nothing identifying is
persisted.

It is intentionally dependency-free and per-process. A multi-replica deployment
would front this with a shared limiter (Redis / the reverse proxy); this layer
is the in-app backstop and the single-node default. All time is injectable for
deterministic tests.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from typing import Callable, Deque, Dict, Tuple


class SlidingWindowLimiter:
    """Allow at most ``max_events`` per ``window_seconds`` for each key."""

    def __init__(
        self,
        max_events: int,
        window_seconds: int,
        *,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.max_events = int(max_events)
        self.window = int(window_seconds)
        self._now = now_fn
        self._events: Dict[str, Deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()
        self._ops = 0  # cheap periodic-GC counter

    def hit(self, key: str) -> Tuple[bool, int]:
        """Record a hit for ``key``. Returns ``(allowed, retry_after_seconds)``.

        When blocked, ``retry_after`` is seconds until the oldest in-window event
        ages out (always >= 1).
        """
        if self.max_events <= 0:  # disabled
            return True, 0
        now = self._now()
        cutoff = now - self.window
        with self._lock:
            dq = self._events[key]
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= self.max_events:
                retry = max(1, int(dq[0] + self.window - now) + 1)
                return False, retry
            dq.append(now)
            self._maybe_gc(now)
            return True, 0

    def _maybe_gc(self, now: float) -> None:
        """Occasionally drop keys whose windows are fully empty (bounds memory)."""
        self._ops += 1
        if self._ops % 512 != 0:
            return
        cutoff = now - self.window
        for k in [k for k, dq in self._events.items() if not dq or dq[-1] <= cutoff]:
            del self._events[k]

    def reset(self, key: str | None = None) -> None:
        with self._lock:
            if key is None:
                self._events.clear()
            else:
                self._events.pop(key, None)
