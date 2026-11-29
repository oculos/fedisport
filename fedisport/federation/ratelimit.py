"""Token buckets, in this process's memory (the web runs as one process).

Each key (an IP address, a server) gets `burst` requests at once and `per_minute` more
every minute. Keys idle long enough to be full again are forgotten, and there are never
more than `max_keys` of them (the oldest go first).
"""

import time
from collections import OrderedDict


class Bucket:
    def __init__(self, per_minute: float, burst: float, max_keys: int = 20_000):
        self.rate = per_minute / 60.0
        self.burst = float(burst)
        self.max_keys = max_keys
        self._keys: OrderedDict[str, tuple[float, float]] = OrderedDict()  # key -> (tokens, at)

    def take(self, key: str, now: float | None = None) -> float:
        """0 if allowed (a token is used), else the seconds until one is free."""
        now = time.monotonic() if now is None else now
        tokens, at = self._keys.pop(key, (self.burst, now))
        tokens = min(self.burst, tokens + (now - at) * self.rate)
        if tokens >= 1:
            self._keys[key] = (tokens - 1, now)
            wait = 0.0
        else:
            self._keys[key] = (tokens, now)
            wait = (1 - tokens) / self.rate if self.rate else 60.0
        while len(self._keys) > self.max_keys:
            self._keys.popitem(last=False)
        return wait

    def reset(self) -> None:
        self._keys.clear()
