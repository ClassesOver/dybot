"""Thread-safe in-memory sliding-window rate limiter for sensitive control-plane endpoints."""

from collections import deque
from math import ceil
from threading import Lock
from time import monotonic

from fastapi import HTTPException


class SlidingWindowLimiter:
    def __init__(self, *, max_calls: int, window_seconds: float, max_keys: int = 4096):
        if max_calls < 1 or window_seconds <= 0:
            raise ValueError("max_calls must be >= 1 and window_seconds > 0")
        self.max_calls = int(max_calls)
        self.window_seconds = float(window_seconds)
        self.max_keys = int(max_keys)
        self._lock = Lock()
        self._buckets: dict[str, deque[float]] = {}

    def check(self, key: str, *, now: float | None = None) -> tuple[bool, int]:
        current = monotonic() if now is None else float(now)
        cutoff = current - self.window_seconds
        with self._lock:
            if len(self._buckets) >= self.max_keys and key not in self._buckets:
                stale = [k for k, q in self._buckets.items() if not q or q[-1] <= cutoff]
                for k in stale:
                    del self._buckets[k]
                if len(self._buckets) >= self.max_keys:
                    evict_key = min(
                        self._buckets.items(),
                        key=lambda item: (len(item[1]), item[1][-1] if item[1] else 0.0),
                    )[0]
                    del self._buckets[evict_key]
            bucket = self._buckets.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.max_calls:
                retry_after = max(1, ceil(self.window_seconds - (current - bucket[0])))
                return False, retry_after
            bucket.append(current)
            return True, 0

    def enforce(self, key: str, *, detail: str = "Too many requests; please retry later") -> None:
        allowed, retry_after = self.check(key)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail=detail,
                headers={"Retry-After": str(retry_after)},
            )
