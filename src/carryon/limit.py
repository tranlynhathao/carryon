"""How often a tenant may ask. A token bucket for each, in the memory of one service process."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable


class Limiter:
    """`rate` requests a second for each tenant, and up to `burst` at once after a pause.

    With several service processes each counts for itself, so together they allow that many times
    as much.
    """

    def __init__(
        self, rate: float, burst: int = 0, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.rate, self.burst = rate, burst or max(1, round(rate))
        self._clock = clock
        self._left: dict[int, tuple[float, float]] = {}  # tokens, and when they were counted
        self._lock = threading.Lock()

    def wait(self, tenant: int) -> float:
        """0 if the tenant may ask now, which is counted; else the seconds until it may."""
        with self._lock:
            now = self._clock()
            tokens, at = self._left.get(tenant, (float(self.burst), now))
            tokens = min(float(self.burst), tokens + (now - at) * self.rate)
            if tokens >= 1:
                self._left[tenant] = tokens - 1, now
                return 0.0
            self._left[tenant] = tokens, now
            return (1 - tokens) / self.rate
