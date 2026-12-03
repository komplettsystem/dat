"""A limit on wrong guesses: too many failed token or invitation attempts from one address and that address waits.

Counted per client address in memory, over a sliding window. The server only sees the address of whatever connects to it: behind a reverse
proxy that is the proxy, so every client shares one count unless `TRANSFORMER_TRUSTED_PROXY=1` tells the server to use the last address in
`X-Forwarded-For`, which only a proxy you control should be allowed to set.
"""
import time
from collections import deque


class FailureLimiter:
    def __init__(self, max_failures: int = 30, window: float = 60.0, clock=time.monotonic):
        self.max_failures, self.window, self.clock = max_failures, window, clock
        self._failures: dict[str, deque] = {}

    def _trim(self, key: str) -> deque:
        q = self._failures.setdefault(key, deque())
        cutoff = self.clock() - self.window
        while q and q[0] <= cutoff:
            q.popleft()
        if not q:
            self._failures.pop(key, None)
        return q

    def wait(self, key: str) -> int:
        """Seconds this client must wait, or 0."""
        q = self._trim(key)
        if len(q) < self.max_failures:
            return 0
        return int(self.window - (self.clock() - q[0])) + 1

    def fail(self, key: str) -> None:
        if len(self._failures) > 10_000:  # forget quiet clients so the table cannot grow without bound
            for k in list(self._failures):
                self._trim(k)
        self._failures.setdefault(key, deque()).append(self.clock())
